# -*- coding: utf-8 -*-
"""Claude Code hooks (wired in .claude/settings.json). The rules live here in code, not in prompts.

- session-context (SessionStart): inject progress, enabled capabilities, generated-file drift, unpushed commits — a new session needn't re-survey.
- pre-bash (PreToolUse Bash): block `--no-verify` / `git commit -n` / force-push to main (the owner's global dead commands) / `git stash`;
  commands writing repo files via redirects / sed -i / tee / python heredocs etc. -> same rules write gate (bashwrite.py).
  Plus the shell discipline gate (shellgate.py): hook bypass / pipes swallowing exit codes / pkill by name / jobs -p reaping / prose backticks.
- post-edit (PostToolUse Edit|Write): editing config/*.toml regenerates the expert files, so generated output always matches the registry.
- pre-write (PreToolUse Write|Edit|MultiEdit): rules write gate — no writing before reading the required rules (rules.py).
- post-read (PostToolUse Read): Claude read a rules file / AGENTS.md / REVIEW_GUIDE.md -> record a receipt.
- codex-pre (Codex PreToolUse, one entry for apply_patch and shell): write gate + dead-command gate + main-session coordination gate.
  codex-post (PostToolUse) records full-read receipts / card edit = read / config edit auto-gen; codex-stop (Stop) is the dispatch wrap-up gate (codexgate.py).
  Codex dev sessions started by dispatch are recognized via a one-time credential (devcred.py, env + file double check).
- qwen-pre (Qwen Code PreToolUse, write_file / edit / run_shell_command): the same write gate + dead-command gate + coordination gate
  (.qwen/settings.json).
- The write gate's required-reading list includes matching feature cards (features.py); Claude editing a card (post-edit) = having read it.
- Main-session coordination gate (all three CLIs): writing src/ services/ tests/ bin/ githooks/ -> blocked, message points to
  `bin/gideon-dev dispatch`; backlog / progress / knowledge / docs stay editable. Claude: checks hook input
  agent_type=gideon-dev; Codex / Qwen hook input has no agent_type and is treated as main session — unless the process env holds
  dispatch's one-time dev credential (`devcred.identity`: token matches the credential file in the state dir, not expired,
  worktree = this repo root), in which case the credential's expert decides.
- Non-dev-machine write gate (machinegate.py): on non-dev machines (other than mac / friday) the **main worktree** (not
  dispatch's linked worktrees) blocks all writes / `git commit` (regardless of gideon-dev); `githooks/pre-commit` is the channel-independent backstop.
- Writes allowed by the write gate are recorded in the claims ledger (claims.py); the commit gate uses it to block "paths changed by another session".
- Background work gate (bggate.py): in headless mode (claude -p / dispatch) pre-agent blocks background Agents,
  Monitor / background Bash pass with a note (additionalContext); stop (Stop) blocks while registered background tasks are unfinished. Interactive sessions unaffected.
- A hook that crashes itself -> allow and log `.rules-gate/errors.log` (fail-open); malformed rules files -> block (fix the rules first).
  If the `bash_violation` gates crash, only they are skipped and the caller still runs the write gate; unreadable registry -> `gideon run` / ssh fail closed.
- Gate deny ledger (denyledger.py): `main` records every block; same session + same gate: stop notice from the 3rd,
  automatic gap item on the 5th.
- Domain coordination gate (domaingate.py): in `pre-bash` / `codex-pre` / `qwen-pre`, the main session (or a session of
  another expert's domain) calling a write capability via `bin/gideon run`, or making non-read-only changes over ssh to a
  managed host -> blocked, pointing to `bin/gideon-dev ask <expert>`; read capabilities and dev sessions unaffected. To decide
  "which expert the calling session is" this gate uses `domain_expert_of`: a subagent's own declared `agent_type` is
  trusted if it is a registered expert, otherwise fall back to the parent session's recorded role. This rule is only for
  this gate (and the expert reading gate); the main-session coordination gate (writing code dirs) still only trusts the
  parent's recorded role (`is_dev_session`/`expert_of` unchanged) — otherwise the main session could start a `gideon-dev`
  subagent and edit code bypassing dispatch, see `test_subagent_inherits_parent_role`.
- Expert required-reading gate (expertgate.py): in the same three events, an expert session (`mode=specialist`) performing
  domain operations before reading its index pack (`.claude/agents/<id>.md`), or without having read the usage doc
  (feature card) of the capability it uses -> blocked.
- Domain-expert dev sessions (devmode.py): code-writing sessions started by dispatch carry `devmode.DEV_ENV` = session id;
  at the coordination gate such a domain-expert session may only change code in its own domain ("changed path -> feature
  card -> card's expert", `dev_expert_of`); the rules write gate / commit gate / review / pre-push treat it exactly like gideon-dev.
"""
from __future__ import annotations

import errno
import fnmatch
import json
import os
import re
import shlex
import stat
import subprocess
import sys
from pathlib import Path

from .. import config as C
from ..core.executor import DISPATCH_SESSION_ENV
from . import gen
from .hookrecovery import EVENTS as EVENTS, recover

NO_VERIFY_RE = re.compile(r"(^|\s)--no-verify(\s|$)")


def _git(*args: str) -> str:
    try:
        return subprocess.run(["git", "-C", str(C.REPO_ROOT), *args], capture_output=True, text=True,
                              timeout=10).stdout.strip()
    except Exception:  # noqa: BLE001
        return ""


_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_GIT_OPTS_WITH_ARG = ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path")
STASH_WHY = ("git stash is forbidden (it sweeps up other sessions' uncommitted changes in the same worktree, leaving no trace). "
             "For a clean tree: use dispatch's separate worktree (or git worktree add); to drop your own changes: git restore <path>; "
             "to unstage your own: git restore --staged <path>")


def _git_sub(toks: list[str]) -> tuple[str, list[str]]:
    """git subcommand and the args after it; skips global options with arguments such as `-C <dir>` / `-c k=v`."""
    i = 1
    while i < len(toks):
        t = toks[i]
        if t in _GIT_OPTS_WITH_ARG:
            i += 2
            continue
        if t.startswith("-"):
            i += 1
            continue
        return t, toks[i + 1:]
    return "", []


def _stash_creates(rest: list[str]) -> bool:
    """`git stash` / `stash push|save` / `stash -u …` create a stash -> True; list / show / pop / apply etc. (recovery paths) are allowed."""
    act = next((t for t in rest if not t.startswith("-")), "")
    return act in ("", "push", "save") or (bool(rest) and rest[0].startswith("-"))


def _git_dash_c(toks: list[str]) -> str | None:
    """The `<dir>` of `git -C <dir> …`; None if absent (pairs with `_git_sub` skipping `-C`; this one extracts its value)."""
    for i, t in enumerate(toks):
        if t == "-C" and i + 1 < len(toks):
            return toks[i + 1]
    return None


def _commit_target_root(toks: list[str], cwd: str | None) -> Path:
    """Which repo this `git commit …` targets: `-C <dir>` first (resolved against cwd), otherwise cwd; fall back to C.REPO_ROOT."""
    base = Path(cwd) if cwd else C.REPO_ROOT
    dash_c = _git_dash_c(toks)
    return (base / dash_c) if dash_c else base


def _toks(seg: str) -> list[str]:
    try:
        return shlex.split(seg)
    except ValueError:
        return seg.split()


def _strip_env(toks: list[str]) -> list[str]:
    while toks and _ENV_ASSIGN_RE.match(toks[0]):
        toks = toks[1:]
    if toks[:1] == ["env"]:
        toks = [t for t in toks[1:] if not _ENV_ASSIGN_RE.match(t)]
    return toks


#: The domain coordination / expert reading gates need the registry (who owns a `gideon run` capability, which managed host an ssh targets) but cannot read it
REGISTRY_BROKEN_WHY = ("Gideon coordination gate: registry unreadable (config/*.toml: {err}); cannot tell which expert owns this `bin/gideon run` / ssh "
                       "or what must be read first -> fail closed. Fix the registry first (`bin/gideon-dev gen` shows the error; domain dev sessions only edit their own entries), then retry; "
                       "commands not touching capabilities / ssh are unaffected")
#: Deciding this `gideon run` / ssh itself failed unexpectedly (not an unreadable registry): equally undecidable -> fail closed
GATE_CRASH_WHY = ("Gideon coordination gate: error while deciding who owns this `bin/gideon run` / ssh and what to read first ({err}, details in .rules-gate/errors.log)"
                  "; undecidable -> fail closed. Most likely another registry under config/ (services.toml etc.) or a feature card is malformed; fix it and retry. Commands not touching capabilities / ssh are unaffected")


def bash_violation(cmd: str, cwd: str | None = None, data: dict | None = None) -> str:
    """Command violates a dead-command rule -> reason; else empty string. Checked per shell segment so quoted text is not misjudged.
    When `data` (hook input) is given and this is not a dev session (by `domain_expert_of`), also runs the domain
    coordination gate (domaingate.py) and the expert reading gate (expertgate.py).
    If these gates crash (unexpected exception) -> log to errors.log and treat only them as not blocking: previously the
    exception reached the hook entry and failed open entirely, skipping the caller's write gates (`bash_pre_write`: rules
    write gate / coordination gate / domain dev gate) too, letting domain dev sessions write gate files."""
    try:
        return _bash_violation(cmd, cwd, data)
    except SyntaxError:
        raise
    except Exception as e:  # only these gates are skipped; the write gate still runs
        _log_error(e)
        return ""


def _bash_violation(cmd: str, cwd: str | None, data: dict | None) -> str:
    for seg in re.split(r"&&|\|\||;|\|", cmd):
        try:
            toks = shlex.split(seg)
        except ValueError:
            toks = seg.split()
        while toks and _ENV_ASSIGN_RE.match(toks[0]):            # GIT_INDEX_FILE=x git commit …
            toks = toks[1:]
        if toks[:1] == ["env"]:
            toks = [t for t in toks[1:] if not _ENV_ASSIGN_RE.match(t)]
        if not toks or toks[0] != "git":
            continue
        sub, rest = _git_sub(toks)
        if sub == "stash" and _stash_creates(rest):
            return STASH_WHY
        if sub in ("commit", "push", "merge", "rebase", "am", "cherry-pick") and "--no-verify" in toks:
            return "--no-verify is forbidden: hooks are the only gate; fix the error itself"
        if sub == "commit" and any(re.fullmatch(r"-[a-zA-Z]*n[a-zA-Z]*", t) for t in rest):
            return "git commit -n is forbidden (= --no-verify)"
        if sub == "push" and any(t in ("-f", "--force") or t.startswith("--force") for t in toks) \
                and any(t in ("main", "origin/main") or t.endswith(":main") for t in toks):
            return "force-push to main is forbidden"
        if sub == "commit":                      # main worktree of a non-dev machine: the commit leg (githooks/pre-commit is the channel-independent backstop)
            from . import machinegate as MG
            root = _commit_target_root(toks, cwd)
            if MG.blocked(root):
                return MG.refusal_text(root)
    from . import shellgate as SG               # shell discipline gate: one rule set for all three CLIs
    why = SG.violation(cmd)
    if why:
        return why
    if forges_role(cmd) or _git_clean_wipes_gate(cmd, cwd):   # session role records are written only by hooks: same for everyone
        return ROLE_FORGE_WHY
    if data is not None:
        from . import mainsession as MS           # interactive main-session privileges
        is_main = MS.is_interactive_main(data)
        sid = str(data.get("session_id") or "")
        if not is_main and MS.forges_token(cmd):
            return "main-session tokens / ledger are written only by hooks; do not touch maincommit / alive / main-ledger under .rules-gate"
        if is_main:
            for seg in re.split(r"&&|\|\||;|\|", cmd):
                t = _strip_env(_toks(seg))
                if t[:1] == ["git"] and _git_sub(t)[0] == "commit":
                    MS.grant_commit(MS.toplevel(_commit_target_root(t, data.get("cwd")), C.REPO_ROOT), sid)
        dom_exp = domain_expert_of(data)          # domain-coordination-specific identity rule, deliberately different from is_dev_session/expert_of
        if dom_exp != DEV_AGENT:
            return _domain_gates(cmd, data, dom_exp, is_main, sid)
    return ""


def _domain_gates(cmd: str, data: dict, dom_exp: str | None, is_main: bool, sid: str) -> str:
    """Domain coordination gate (dev sessions are exempt entirely) + expert reading gate. If deciding fails = cannot tell
    who owns this `gideon run` / ssh or what to read first -> fail closed; never let the outer wrapper treat it as "not blocked" (that would fail these gates open)."""
    from . import domaingate as DG
    from . import expertgate as EG
    if is_main:
        try:
            for host, mid, remote in DG.ssh_writes(cmd):
                _record_main_ssh(sid, f"{host}({mid}): {remote}")
        except Exception as e:  # can't record: interactive main-session ssh is allowed anyway; never skip the gideon run check in the same command because of it
            _log_error(e)
    try:
        if (dom_exp is None and data.get("agent_type") and not _expert_ids() and DG.touches_domain(cmd)
                and not (data.get("agent_type") == DEV_AGENT and not data.get("agent_id"))):
            # expert registry unreadable: a session declaring agent_type can't be mapped to an expert (the reading gate can't cover it); touching capabilities / ssh fails closed
            return REGISTRY_BROKEN_WHY.format(err="expert registry unreadable; cannot map agent_type to an expert")
        why = DG.violation(cmd, dom_exp, allow_ssh=is_main)
        if why:
            return "Gideon coordination gate: " + why
        why = EG.violation(cmd, dom_exp, sid)
        if why:
            return "Gideon expert reading gate: " + why
    except C.ConfigError as e:              # only read for segments that need the registry: unreadable = undecidable -> fail closed
        _log_error(e)
        return REGISTRY_BROKEN_WHY.format(err=" ".join(str(e).split())[:200] or type(e).__name__)
    except Exception as e:  # malformed service registry, feature-card read error…: do not call it a broken registry, and do not allow either
        _log_error(e)
        return GATE_CRASH_WHY.format(err=type(e).__name__)
    return ""


def _record_main_ssh(sid: str, what: str) -> None:
    from . import mainsession as MS
    MS.record(C.REPO_ROOT, sid, "ssh", what)


def _backlog_lines(limit: int = 10) -> list[str]:
    try:
        from . import backlog as B
        bl = B.Backlog()
        items = bl.active()
    except Exception as e:  # noqa: BLE001
        return [f"(backlog unreadable: {e})"]
    warn = [f"- {w}" for w in bl.warning.splitlines() if w]      # reading the cache / outbox not flushed: never swallow
    if not items:
        return [*warn, "(no active backlog items)"]
    out = [*warn, *(f"- {i.id} {i.priority} {i.status} {i.expert}:{i.title}" for i in items[:limit])]
    if len(items) > limit:
        out.append(f"- … {len(items) - limit} more")
    return out


def _dispatch_lines() -> list[str]:
    """Dispatch queue summary: running or not, current item, last 3 results + one usage line; if unreadable say so, never swallow."""
    try:
        from . import dispatch as D
        st = D.status()
    except Exception as e:  # noqa: BLE001
        return [f"(dispatch status unreadable: {e})"]
    cur = st.get("current")
    head = "- dispatcher: " + ("running" if st.get("running") else "not running")
    if cur:
        head += f"; current {cur.get('item')} ({cur.get('agent')})"
    if st.get("blocked"):
        head += f"; parked {len(st['blocked'])}"
    out = [head]
    for r in (st.get("recent") or [])[-3:]:
        out.append(f"- recent {r.get('item')} {r.get('result')}: {str(r.get('detail', ''))[:40]}")
    out.append("- usage: file -> bin/gideon-dev backlog add … --auto; start -> bin/gideon-dev dispatch start --queue; progress -> bin/gideon-dev dispatch status")
    return out


def session_context(dev: bool = True, who: str = "gideon-dev") -> str:
    reg = C.load(check_handlers=False)
    enabled = [c.id for c in reg.capabilities if c.enabled]
    proposed = [c.id for c in reg.capabilities if c.status == "proposed"]
    drift = gen.generate(check=True)
    ahead = _git("rev-list", "--count", "@{u}..HEAD")
    dirty = _git("status", "--porcelain")
    prog = (C.REPO_ROOT / "progress.md")
    head = ""
    if prog.exists():
        head = "\n".join(prog.read_text(encoding="utf-8").splitlines()[:40])
    role = (f"## Gideon dev session (you are {who}; read AGENTS.md first" + ("" if who == "gideon-dev" else
            "; domain dev session: only change code in your own domain, see docs/dev/dev-discipline.md") + ")" if dev else
            "## Gideon main session (coordinate only: writing " + " ".join(CODE_DIRS) + " is blocked; send code work via bin/gideon-dev dispatch to a gideon-dev session)")
    lines = [
        role,
        f"- enabled capabilities ({len(enabled)}): {', '.join(enabled)}",
        f"- to implement (proposed {len(proposed)}): {', '.join(proposed)}",
        f"- generated-file drift: {'none' if not drift else ', '.join(str(p.relative_to(C.REPO_ROOT)) for p in drift) + ' -> run bin/gideon-dev gen'}",
        f"- unpushed commits: {ahead or '?'}; worktree: {'clean' if not dirty else 'dirty'}",
        "- before writing repo files read AGENTS.md, REVIEW_GUIDE.md, applicable rules and matching feature cards (the write gate blocks; bin/gideon-dev context --files …)",
        "- all LLM / agent use goes through gideon.agents.runner: local Qwen -> Codex (auto account switch) -> agy (pool picks the slot) -> Claude (auto switch on rate limit; stops at month end); no separate accounts",
        ("- this session is supervised by gideon-dev dispatch for rate limits and resume: do not use relay start; wrap up with relay done / block per the dispatch prompt"
         if os.environ.get(DISPATCH_SESSION_ENV) else
         "- for long tasks start the rate-limit relay first: bin/gideon-dev relay start --nudge-idle-min 20"),
        *([] if dev else ["- Alex points out a wrong model answer → run bin/gideon-dev mistakebook record on the spot (code-rule problems get a backlog item instead; docs/design/mistakebook.md)"]),
        "", "### Active backlog (bin/gideon-dev backlog list)", *_backlog_lines(),
        "", "### Dispatch queue (bin/gideon-dev dispatch status)", *_dispatch_lines(),
        "", "### progress.md (first 40 lines)", head,
    ]
    return "\n".join(lines)


def _cmd_text(tool_input: dict) -> str:
    c = tool_input.get("command") if isinstance(tool_input, dict) else ""
    if isinstance(c, list):
        parts = [str(x) for x in c]
        if len(parts) >= 3 and parts[-2] in ("-c", "-lc"):      # ["bash", "-lc", "<script>"]
            return parts[-1]
        return shlex.join(parts)
    return str(c or "")


def _repo_rel(path: str, follow_last: bool = True) -> str | None:
    """follow_last=False: do not follow a trailing symlink (judge the directory entry itself; mv / ln -T replace this in-repo entry)."""
    if not path:
        return None
    p = Path(path)
    if not p.is_absolute():
        p = C.REPO_ROOT / p
    try:
        q = p.resolve() if (follow_last or p.name in ("", ".", "..")) else p.parent.resolve() / p.name
        rel = q.relative_to(C.REPO_ROOT.resolve())
    except ValueError:
        return None                       # files outside the repo are not governed by this repo's rules
    s = str(rel)
    if s.startswith((".rules-gate", ".venv", ".git/")):
        return None
    return s


def gate_message(session: str, missing: list[tuple[str, str]]) -> str:
    from . import rules as RL
    ids = " ".join(f for f, _ in missing)
    lines = ["⛔ Gideon rules write gate: before writing this file you still need to read the following (read first, then write; never read and write in the same parallel batch):"]
    lines += [f"  - {f} —— {why}" for f, why in missing]
    lines += ["Ways to read (pick one):", "  · use the Read tool (Claude) / read_file (agy, without StartLine/EndLine) to read each file above in full",
              f"  · or run: bin/gideon-dev rules read --session {session} {ids}",
              f"  · or assemble the whole pack at once: bin/gideon-dev context --session {session} --files <files to change…>"]
    return "\n".join(lines)


BASH_UNKNOWN_REL = "(file written by a shell command; target not recognized)"


# ---- main-session coordination gate ----
# Measured (Claude Code 2.1.302, docs/dev/agents.md "main session only coordinates"):
#   main-session hook input has no agent_type; `claude --agent X` sessions always carry agent_type=X (even on resume without --agent);
#   subagents carry agent_id + their own agent_type, with the parent's session_id.
DEV_AGENT = "gideon-dev"
#: `.claude/agents/` and `.agents/agents/` are included (otherwise an expert session could delete its own index pack and
#: expertgate.required() would stop requiring it; these are generated files, changed only by gideon-dev via gen.py).
CODE_DIRS = ("src/", "services/", "tests/", "bin/", "githooks/", ".claude/agents/", ".agents/agents/")
_SID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


# ---- session role records are written only by hooks ----
# A subagent's identity (`expert_of`) comes from the parent's role recorded at `.rules-gate/roles/<session>`; `_repo_rel`
# strips .rules-gate entirely, so the write / coordination gates never saw it — a session could write gideon-dev there,
# start an Agent, and the subagent could write code dirs freely. Now:
# (1) any session (incl. main and gideon-dev) writing this dir via Write / Edit / patch / shell is blocked (`role_path_hit`
#   in `coord_gate`, `forges_role` in `bash_violation`); (2) pre-agent (when the parent starts a subagent, agent_type given by the CLI) re-records the true identity.
# Writes the gate can't recognize (running a script file) and subagents editing the record remain gaps: backstop in docs/dev/agents.md "main session only coordinates".
ROLES_SUBDIR = "roles"
_GATE_DIR = ".rules-gate"
ROLE_FORGE_WHY = ("Session role records (roles/<session> under .rules-gate) are written only by hooks: subagents inherit the parent's identity from them; "
                  "a session writing / changing / deleting / linking / replacing them = forging identity to bypass the coordination and domain dev gates. "
                  "To change code: main session -> bin/gideon-dev backlog intake + dispatch; domain session -> backlog add --expert <owner>. "
                  "To just look at a record: use the Read tool; if a commit message mentions this path -> use git commit -F <file outside the repo>")
ROLE_REFRESH_WHY = ("⛔ Gideon coordination gate: failed to re-record the role from this session's true identity before starting a subagent ({err}); the subagent would inherit an unverified identity, "
                    "so it is not started. Check .rules-gate permissions / whether the dir was replaced, fix it and retry; details in .rules-gate/errors.log")
_WORD_SPLIT_RE = re.compile(r"[\s;|&<>()`=,+:{}\[\]]+")   # `:{}[]`: keys/values in JSON arguments


def _gate_seg(seg: str) -> bool:
    """A path segment (already casefolded) is / can expand to `.rules-gate`: bash requires a literal leading dot, so globs only match dot-leading segments."""
    return seg == _GATE_DIR or (seg.startswith(".") and fnmatch.fnmatchcase(_GATE_DIR, seg))


def _roles_seg(seg: str, need_alpha: bool = False) -> bool:
    return bool(seg) and (not need_alpha or any(ch.isalpha() for ch in seg)) and fnmatch.fnmatchcase(ROLES_SUBDIR, seg)


def _role_parts_hit(parts: tuple[str, ...]) -> bool:
    low = [p.casefold() for p in parts]
    for i, p in enumerate(low):
        if _gate_seg(p) and (i == len(low) - 1 or _roles_seg(low[i + 1])):
            return True                 # the whole .rules-gate replaced / deleted, or the next segment is (can expand to) roles
    return False


# Reading / writing / deleting records opens each level from this repo's `.rules-gate` with `O_NOFOLLOW | O_DIRECTORY`
# and operates relative to the dir fd: islink-then-open-by-path can be raced into following a symlink, and a symlinked `.rules-gate` would write outside the repo.
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIR = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | _O_NOFOLLOW


_ABSENT_ERRNOS = {errno.ENOENT, errno.ELOOP, errno.ENOTDIR, errno.EMLINK}   # absent / symlink (BSD reports EMLINK) / not a directory


def _roles_fd(create: bool) -> int | None:
    """Open this repo's `.rules-gate/roles` -> dir fd. Any level absent / a symlink / not a directory -> None (read / delete:
    treat as no record); other errors (permissions, I/O) are raised — treating them as "none" on delete would leave a stale identity.
    create=True: create missing levels; roles being a symlink / file -> remove that entry and recreate (relative to the real `.rules-gate` fd, never following links);
    `.rules-gate` itself a symlink / not a directory -> raise OSError (left untouched; pre-agent then refuses to start the subagent)."""
    gate = str(C.REPO_ROOT / _GATE_DIR)
    try:
        gfd = os.open(gate, _O_DIR)
    except FileNotFoundError:
        if not create:
            return None
        os.makedirs(gate, exist_ok=True)
        gfd = os.open(gate, _O_DIR)
    except OSError as e:
        if not create and e.errno in _ABSENT_ERRNOS:
            return None
        raise
    try:
        try:
            return os.open(ROLES_SUBDIR, _O_DIR, dir_fd=gfd)
        except FileNotFoundError:
            if not create:
                return None
        except OSError as e:
            if not create:
                if e.errno in _ABSENT_ERRNOS:
                    return None
                raise
            if stat.S_ISDIR(os.stat(ROLES_SUBDIR, dir_fd=gfd, follow_symlinks=False).st_mode):
                raise                    # a directory that can't be opened (permissions): raise as-is
            os.unlink(ROLES_SUBDIR, dir_fd=gfd)
        try:
            os.mkdir(ROLES_SUBDIR, dir_fd=gfd)
        except FileExistsError:
            pass
        return os.open(ROLES_SUBDIR, _O_DIR, dir_fd=gfd)
    finally:
        os.close(gfd)


def _read_role(session: str) -> str | None:
    """Read the parent session's role record. Only the shape hooks write is accepted: `.rules-gate` / roles are real dirs, the
    record is a regular file with a single name (`O_NOFOLLOW`: replaced by a symlink = rejected; `O_NONBLOCK`: a FIFO
    can't hang the hook and its content is rejected; hard-link count != 1 = someone left an alias outside the gate, rejected).
    Unrecognized -> None (treated as main session, fail closed; the next hook rewrites it as a new file with the true identity)."""
    if not _SID_RE.match(session or ""):
        return None
    try:
        rfd = _roles_fd(create=False)
    except OSError:
        return None
    if rfd is None:
        return None
    try:
        fd = os.open(session, os.O_RDONLY | _O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0), dir_fd=rfd)
    except OSError:
        return None
    finally:
        os.close(rfd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return None
        return os.read(fd, 256).decode("utf-8", "replace").strip() or None
    except OSError:
        return None
    finally:
        os.close(fd)


def _drop_role(session: str) -> None:
    """Remove the record: delete only the entry itself (a symlink removes the link, not its target); a record replaced by a
    directory is NOT deleted recursively (the reader rejects non-regular files). roles / `.rules-gate` unopenable (permissions, I/O) -> raise; pre-agent then refuses to start the subagent."""
    rfd = _roles_fd(create=False)
    if rfd is None:
        return                           # absent / roles or .rules-gate replaced by a symlink: the reader rejects it anyway
    try:
        os.unlink(session, dir_fd=rfd)
    except FileNotFoundError:
        pass
    except OSError:
        if not stat.S_ISDIR(os.stat(session, dir_fd=rfd, follow_symlinks=False).st_mode):
            raise
    finally:
        os.close(rfd)


def _write_role(session: str, at: str) -> None:
    """Atomic swap: create a random temp file in the roles dir fd with `O_EXCL | O_NOFOLLOW`, write it, then `os.replace` —
    writing in place could follow a record replaced by a symlink into another file (another session's record, repo code). Record replaced by a directory -> replace fails and raises (no recursive delete)."""
    import secrets
    rfd = _roles_fd(create=True)
    if rfd is None:
        raise OSError("cannot open roles directory")
    tmp = f".{session}.{secrets.token_hex(6)}.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW, 0o644, dir_fd=rfd)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(at + "\n")
            os.replace(tmp, session, src_dir_fd=rfd, dst_dir_fd=rfd)
        except BaseException:
            try:
                os.unlink(tmp, dir_fd=rfd)
            except OSError:
                pass
            raise
    finally:
        os.close(rfd)


def role_path_hit(path: str, base: Path | None = None) -> bool:
    """The write target lies inside the session role records dir, or is it / the `.rules-gate` containing it -> True. Both
    the literal path (`normpath`) and the symlink-resolved path (dangling ones too) are checked, case-insensitively (macOS
    disks); a wildcard next segment counts if it can expand to roles; any repo's `.rules-gate` counts (main repo / worktree).
    A roles dir replaced by a symlink is not followed (reads and writes go via dir fd + `O_NOFOLLOW`, so the target is never
    treated as a record; following it would treat e.g. the repo root as the records dir)."""
    if not path:
        return False
    p = Path(path)
    if not p.is_absolute():
        p = (base or C.REPO_ROOT) / p
    try:
        real = os.path.realpath(p)
    except (OSError, ValueError):
        return True                     # undecidable (path contains NUL etc.) = fail closed
    return _role_parts_hit(Path(os.path.normpath(p)).parts) or _role_parts_hit(Path(real).parts)


def forges_role(cmd: str) -> bool:
    """The command text names the session role records dir (like `mainsession.forges_token`: mentioning counts, reads are
    blocked too; use the Read tool to look). Split into simple commands via `bashwrite.segments` (`;` inside quotes doesn't
    split) + heredoc bodies; **within one segment**: strip quotes / backslashes, collapse `/./` and extra `/`, case-insensitive,
    split words on whitespace / shell symbols / `=` `,` `+` and then on `/`; one segment is (can expand to) `.rules-gate`
    (`_gate_seg`; other dir names containing rules-gate don't count) and one segment with letters matches roles (`r*`,
    `rol?s` count, bare `*` doesn't) -> counts. `os.path.join('.rules-gate', 'roles')` counts; `ls .rules-gate && grep roles src/`
    is two segments and doesn't; `cd .rules-gate && echo > roles/x` text doesn't count — the write target is caught by `role_path_hit`."""
    from . import bashwrite as BW
    for seg in BW.segments(cmd or ""):
        s = re.sub(r"[\"'\\]", "", seg).casefold()
        s = re.sub(r"/(?:\./)+", "/", s)
        s = re.sub(r"/{2,}", "/", s)
        parts = [g for w in _WORD_SPLIT_RE.split(s) for g in w.split("/") if g]
        if any(_gate_seg(g) for g in parts) and any(_roles_seg(g, need_alpha=True) for g in parts):
            return True
    return False


def _git_clean_wipes_gate(cmd: str, cwd: str | None) -> bool:
    """`git clean -x / -X` also deletes ignored files = `rm -rf .rules-gate` (role records, read receipts, claims all gone).
    Where deletion starts is resolved by `bashwrite.git_clean_starts` (`cd` / `-C` / `bash -c` / option order all count);
    a start covering this repo's `.rules-gate` (its ancestor, itself or inside it) or undecidable -> counts. `-e` is no protection (under `-X`, `-e` deletes more)."""
    from . import bashwrite as BW
    base = Path(cwd) if cwd else C.REPO_ROOT
    return any(t == BW.UNKNOWN or _covers_gate(Path(t)) for t in BW.git_clean_starts(cmd, base))


def _covers_gate(p: Path) -> bool:
    """Deletion start p is an ancestor of .rules-gate (incl. the repo root) / .rules-gate itself / inside it. Checks this
    repo's and the worktree p belongs to (`git -C <main repo / other worktree> clean -x` deletes that side's session records)."""
    try:
        rp = Path(os.path.realpath(p))
        q = str(rp).casefold()
        gates = {os.path.realpath(C.REPO_ROOT / _GATE_DIR).casefold()}
        top = next((d for d in (rp, *rp.parents) if (d / ".git").exists()), None)
        if top is not None:
            gates.add(os.path.realpath(top / _GATE_DIR).casefold())
    except (OSError, ValueError):
        return True
    return any(g == q or g.startswith(q.rstrip(os.sep) + os.sep) or q.startswith(g + os.sep) for g in gates)


def _expert_ids() -> frozenset[str]:
    """Registered expert ids (`config/experts.toml`); unreadable -> empty set, so `expert_of` judges everyone "not an
    expert" (= main-session treatment): with broken config, block domain operations conservatively rather than allow by
    mistake. Reads only the expert registry (`C.load_experts`): broken capability / machine registries don't change session identity — domain sessions can edit those entries, not the expert registry."""
    try:
        return frozenset(e.id for e in C.load_experts())
    except Exception:  # unreadable -> strict (any escaping exception would crash dev_expert_of and fail the hook open)
        return frozenset()


def note_session_role(data: dict) -> None:
    """A top-level session (no agent_id) records which expert it is (only agent_types in the expert registry are recorded),
    so its subagents can look up the parent's identity; `is_dev_session` / `expert_of` both read this record (extended from
    "is it a dev session" to "which expert", for the domain coordination gate).
    An agent_type that is not a registered expert (unregistered name, unreadable registry) also erases the record —
    previously only a missing agent_type erased it, so a record forged to gideon-dev survived for subagents to inherit;
    writes use an atomic swap (`_write_role`), and unrecognized shapes are cleared and rewritten."""
    if data.get("agent_id"):
        return
    sid = str(data.get("session_id") or "")
    if not _SID_RE.match(sid):
        return
    at = data.get("agent_type")
    if at and at in _expert_ids():
        if _read_role(sid) != at:
            _write_role(sid, at)
    elif at or data.get("hook_event_name") != "SessionStart":
        _drop_role(sid)                # a resumed SessionStart has no agent_type; can't erase based on it


def _dev_cred(data: dict):
    """Top-level sessions without `agent_type` / `agent_id` (CLIs without `--agent`, e.g. Codex) check dispatch's one-time
    dev credential (`devcred.identity`); sessions with `agent_type` (Claude / agy) trust only the CLI-given identity, never the credential."""
    if data.get("agent_id") or data.get("agent_type"):
        return None
    from . import devcred as DC
    try:
        cred = DC.identity()
    except (OSError, ValueError):
        return None
    # engine=agy credentials are only for native agy sessions (`_agy_cred`): agy has no SHELL_EXCLUDE like codex, the credential is in its tool subprocesses' env,
    # ⛔ letting a `claude -p` / `codex` it starts (without --agent) pose as a dev session
    return None if cred is not None and cred.engine == "agy" else cred


def _agy_cred():
    """The one-time credential dispatch issued to the agy dev session (`devcred`, engine=agy); not that / unreadable → None."""
    from . import devcred as DC
    try:
        cred = DC.identity()
    except (OSError, ValueError):
        return None
    return cred if cred is not None and cred.engine == "agy" else None


def expert_of(data: dict) -> str | None:
    """Which expert this session is (only ids registered in `experts.toml`); top level: `agent_type` (else the dev
    credential `_dev_cred`); subagents: the identity recorded by the parent (same `session_id`). Not a registered expert
    (no `--agent`, or an unregistered name) -> None; domaingate.py treats it as the main session."""
    if not data.get("agent_id"):
        at = data.get("agent_type")
        if not at and (cred := _dev_cred(data)) is not None:
            at = cred.expert
        return at if at and at in _expert_ids() else None
    return _read_role(str(data.get("session_id") or ""))


def is_dev_session(data: dict) -> bool:
    """Top level: agent_type; subagents: whether the parent (same session_id) was recorded as a dev session.
    Only for the main-session coordination gate (writing code dirs, `coord_gate`) — deliberately ignores a subagent's own
    declared `agent_type`, otherwise the main session could start a `gideon-dev` subagent via the Agent tool and edit code
    bypassing dispatch (locked by `test_subagent_inherits_parent_role`). The domain coordination gate uses `domain_expert_of` instead."""
    return expert_of(data) == DEV_AGENT


def domain_expert_of(data: dict) -> str | None:
    """"Which expert this call is" for the domain coordination gate (domaingate.py) / expert reading gate (expertgate.py):
    a subagent's own declared `agent_type` is trusted first (if registered in `experts.toml`), else fall back to the
    parent's recorded role (`expert_of`).

    Why: the main session (no `--agent`) started a `subagent_type=gideon-dev` subagent via the Agent tool for live
    verification (non-read-only ssh to a managed host); `expert_of` only looks at the parent's recorded role, the main
    session is no expert, so the subagent was treated as "main session" and the domain coordination gate blocked the
    verification, forcing a detour through `ask`. But a subagent's hook-input `agent_type` is its own declared type
    (`docs/dev/agents.md`, "measured hook input": `session_id` is the parent's, `agent_type` the subagent's), so there is
    no reason not to trust it — which also fixes "other expert subsessions are judged by their own domain" (a `gideon-ha`
    subagent started by main is now judged as `gideon-ha` instead of being blocked from every domain as "main session").
    `agent_type` not a registered expert (`general-purpose`, missing, misspelt) -> fall back to `expert_of` (parent's
    recorded role), so a `general-purpose` subagent of a dev session still inherits the dev identity.

    Not used by `coord_gate` (writing code dirs), see `is_dev_session` — that one deliberately trusts only the parent's record.
    """
    at = data.get("agent_type")
    if at and at in _expert_ids():
        return at
    return expert_of(data)


def dev_expert_of(data: dict) -> str | None:
    """Which expert this session **writes code** as: gideon-dev session -> "gideon-dev"; a domain expert's dev session
    (dispatch set `devmode.DEV_ENV` = this session id, rule `devmode.is_domain_dev`) -> that expert; a Codex dev session
    started by dispatch (one-time dev credential `_dev_cred`) -> the credential's expert; everything else (main session,
    ask / ops expert sessions, interactive Codex / Qwen) -> None. Identity, like `is_dev_session`, comes only from the parent's record; never trusts a subagent's self-report."""
    from . import devmode as DM
    who = expert_of(data)
    if who == DEV_AGENT:
        return who
    sid = str(data.get("session_id") or "")
    if DM.is_domain_dev(who, sid):
        return who
    at = str(data.get("agent_type") or "")
    if at and data.get("_agy_native") and not data.get("agent_id") and (cred := _agy_cred()) is not None \
            and cred.expert == at:
        # agy dev session started by dispatch: agy issues the session id, which won't match DEV_ENV; identity = the parent's argv --agent
        # (agyproc, the session can't change it) and must match the expert in the dispatch-issued credential (engine=agy). Broken registry (who=None) is strict too:
        # gideon-dev always qualifies, an unrecognizable domain expert → UNKNOWN_EXPERT (⛔ falling back to main-session treatment)
        if at == DEV_AGENT:
            return DEV_AGENT
        return at if (who and DM.is_specialist(at)) else DM.UNKNOWN_EXPERT
    if (cred := _dev_cred(data)) is not None:
        # dispatch's dev credential (Codex dev session): the expert in it is written by dispatch (the session can't change its env);
        # gideon-dev always qualifies; a domain expert must be recognizable as mode=specialist in the registry, otherwise (broken registry) treat as an unrecognized domain expert, strictly
        if cred.expert == DEV_AGENT:
            return DEV_AGENT
        return cred.expert if DM.is_specialist(cred.expert) else DM.UNKNOWN_EXPERT
    if sid and os.environ.get(DM.DEV_ENV, "") == sid:
        # A code-writing session marked by dispatch but unidentifiable (experts.toml broken -> empty expert id set -> used to be
        # treated as main session, whose coordination gate only checks code dirs, so gate files slipped through): top-level
        # agent_type comes from Claude Code (the session can't change it); gideon-dev stays as is; anything else is treated as
        # an unrecognized domain expert, strictly — nothing with an owner is allowed: neither the expert registry nor owned entries of shared registries, only config/ tables without per-entry ownership
        if not data.get("agent_id") and data.get("agent_type") == DEV_AGENT:
            return DEV_AGENT
        return DM.UNKNOWN_EXPERT
    return None


def _context_dev_expert(data: dict) -> str | None:
    """For SessionStart: on resume SessionStart has no agent_type (measured), so fall back to the record. The role file may
    now record other experts; accept "records gideon-dev" or "records a domain expert + this is a dispatch-started code-writing session"."""
    from . import devmode as DM
    who = dev_expert_of(data)
    if who and who != DM.UNKNOWN_EXPERT:
        return who
    rec = _read_role(str(data.get("session_id") or "")) or ""
    if rec == DEV_AGENT or DM.is_domain_dev(rec, str(data.get("session_id") or "")):
        return rec
    return who                     # dispatch marked a dev session but it's unidentifiable -> UNKNOWN_EXPERT (still a dev session, judged strictly on writes)


def _context_is_dev(data: dict) -> bool:
    return _context_dev_expert(data) is not None


def coord_message(rels: list[str]) -> str:
    shown = ", ".join(rels[:5]) + (" …" if len(rels) > 5 else "")
    return "\n".join([
        f"⛔ Gideon main session only coordinates, does not change code ({' '.join(CODE_DIRS)}): {shown}",
        "All code goes through dispatch to a dev session (domain code to that domain's expert, generic code to gideon-dev; dispatch.agent_for decides). Any one-line request from the owner (\"add X\") is split into items first; you don't decide how to split it:",
        "  1. Split and file: bin/gideon-dev backlog intake '<the owner's sentence>'"
        " (splits by ownership into code / config items with dependencies; if it can't, follow the reason it reports and manually run"
        " backlog add --title … --accept … --auto)",
        "  2. Dispatch: bin/gideon-dev dispatch run <item id> (foreground) or dispatch start <item id> (background); progress via dispatch status",
        "The main session may still edit planning/, progress.md, knowledge/ and docs/ directly.",
        f"(Rule: hook input agent_type={DEV_AGENT}, or a dispatch-started domain-expert code session (devmode.DEV_ENV) / Codex dev session (one-time dev credential, devcred.py) counts as a dev session; to edit by hand, open `claude --agent {DEV_AGENT}` or `agy --agent {DEV_AGENT}`; for Codex use `dispatch run <id> --engine codex`. Docs: docs/dev/agents.md)",
    ])


def coord_gate(data: dict, files: list[str], unknown_in_repo: bool = False,
               edit: dict | None = None, new_trees: list[str] | None = None,
               shell: bool = False) -> tuple[int, str]:
    """Main session (and its subagents) writing code dirs -> blocked; gideon-dev sessions pass; a domain expert's dev session
    may only write its own domain's code (changed path -> feature card -> card's expert, `devmode.foreign_files`). Codex /
    Qwen have no agent_type and are treated as main session (blocked; aligned with codex-pre / qwen-pre, see docs); a Codex
    dev session started by dispatch carries a one-time dev credential and is judged by its expert (`_dev_cred`).
    edit: tool_input of Claude's single-file write tools (Write / Edit / MultiEdit); the domain dev gate uses it to compute
    which entries of shared registries changed; shell / patch writes don't provide it (content unknown). Not given for Qwen:
    it has no agent_type, a dispatch mark makes it an unrecognized expert, and no owned entry belongs to it anyway.
    new_trees: destinations where a shell command drops something whose contents can't be judged (outside the repo /
    unrecognized source dir, `bashwrite._carried`): domain dev sessions are always blocked (it may bring in conftest.py / pytest config).
    Session role records (`role_path_hit`) are checked first: not even gideon-dev may write them (forging for another session is also a bypass)."""
    forged = [f for f in files if f and role_path_hit(f)]
    if forged:
        return 2, f"⛔ Gideon coordination gate: {ROLE_FORGE_WHY}\nwrite targets: {', '.join(forged[:5])}"
    dev = dev_expert_of(data)
    if dev == DEV_AGENT:
        return 0, ""
    rels = [r for r in (_repo_rel(f) for f in files) if r and r.startswith(CODE_DIRS)]
    if dev:
        from . import devmode as DM
        # Check ownership of every in-repo write target (checking only code dirs + config/ missed the gates' own files such
        # as .claude/settings.json and rules/); a directory itself as target (`mv config x`, the repo root ".") is checked too
        absf = [(f, Path(f) if Path(f).is_absolute() else C.REPO_ROOT / f) for f in files if f]
        registry_paths = DM.registry_targets((p for _, p in absf), expand_globs=shell)
        if registry_paths is None:
            return 2, DM.foreign_message(dev, [("(registry wildcard write target not recognized; use a literal path)", (DM.UNKNOWN_OWNER,))])
        owned = dict.fromkeys(r for r in (_repo_rel(f) for f in files) if r is not None)
        owned.update(dict.fromkeys(registry_paths))
        edits = dict.fromkeys(owned, edit) if isinstance(edit, dict) and len(absf) == 1 else None
        hits = DM.foreign_files(dev, owned, edits=edits, registry_paths=registry_paths)
        hits += [(f, (DM.HARDLINK,)) for f, p in absf if DM.hardlinked(p)]
        hit_rels = {h[0] for h in hits}
        hits += [(f, (DM.IDENTITY,)) for f, p in absf if _repo_rel(f) not in hit_rels and DM.same_as_identity(p)]
        hits += [(r, (DM.NEW_TREE,)) for r in dict.fromkeys(      # destinations judged by the entry itself and by following links; either inside the repo counts
            x for t in new_trees or () for x in (_repo_rel(t, follow_last=False), _repo_rel(t)) if x is not None)]
        if unknown_in_repo:                     # unrecognized target = ownership undecidable; domain sessions fail closed
            hits.append((BASH_UNKNOWN_REL, (DM.UNKNOWN_OWNER,)))
        return (2, DM.foreign_message(dev, hits)) if hits else (0, "")
    if unknown_in_repo:
        rels.append(BASH_UNKNOWN_REL)
    if not rels:
        return 0, ""
    msg = coord_message(rels)
    return 2, msg + ("\n" + UNKNOWN_HINT if unknown_in_repo else "")


#: Rewrite advice when the target is not recognized (e.g. the main session writing to a scratchpad via `$SP/…` with the variable undefined in this command).
UNKNOWN_HINT = "\n".join([
    "Can't tell where this command writes (most likely a variable in the target isn't defined in this command, or an inline script doesn't hard-code its path). If the target is outside the repo (scratchpad etc.), rewrite as:",
    "  - use the Write tool with an absolute path; or",
    "  - define the variable in the same command before using it: SP=/absolute/path; cat > \"$SP/x.sql\" <<'EOF' … (shell state does not persist across commands); or",
    "  - write the literal absolute path as the target.",
    "  (`cd` / `git -C` into a variable / `$(…)`-computed dir is also unrecognizable: write the literal dir.)",
])


def _in_repo(cwd: Path) -> bool:
    try:
        cwd.resolve().relative_to(C.REPO_ROOT.resolve())
        return True
    except (ValueError, OSError):
        return False


def _above_repo(target: str) -> bool:
    """target is an ancestor dir of this repo root (excluding the root itself; compared by real path)."""
    try:
        root, t = C.REPO_ROOT.resolve(), Path(target).resolve()
        return t != root and t in root.parents
    except (OSError, RuntimeError, ValueError):
        return False


def _unknown_in_repo(targets: list[str], bases: list[Path | None], start: Path) -> bool:
    """Does an unrecognized write target count as writing in-repo: any dir this command may be in when it gets there
    (`bashwrite.write_targets` unknown_at: the start, dirs visited via `cd` / `pushd` / `git -C`; unrecognizable dir = None)
    is in the repo or unrecognizable -> counts. Checking only the tool's start dir let `git -C repo checkout -- "$F"` or `cd repo && python - <<EOF` from outside slip through."""
    from . import bashwrite as BW
    if BW.UNKNOWN not in targets:
        return False
    return any(b is None or _in_repo(b) for b in (bases or [start]))


def bash_pre_write(session: str, cmd: str, cwd: str | None, data: dict | None = None) -> tuple[int, str]:
    """A shell command writing repo files goes through the write gate like the Write tool. Unrecognized target: blocked only
    if a dir this command passes through (start, `cd` / `git -C` targets) is in the repo (`_unknown_in_repo`). With data (Claude hook input) the coordination gate runs first."""
    from . import bashwrite as BW
    base = Path(cwd) if cwd else C.REPO_ROOT
    at: list[Path | None] = []
    targets = BW.write_targets(cmd, base, unknown_at=at)
    files = [t for t in targets if t != BW.UNKNOWN]
    unknown = _unknown_in_repo(targets, at, base)
    if data is not None:
        cfiles, cunknown, cnew = files, unknown, []
        if dev_expert_of(data) not in (None, DEV_AGENT):   # domain dev session: files changed by path through git subcommands are ownership-checked too
            from . import devmode as DM
            gat: list[Path | None] = []
            gnew: list[str] = []            # destinations newly brought in from a source whose contents can't be judged
            gt = BW.write_targets(cmd, base, git=True, unknown_at=gat, new_trees=gnew, root=C.REPO_ROOT,
                                  gate_names=DM.GATE_BASENAMES)
            # a target that is an ancestor of this repo (`git --work-tree=<ancestor> apply`, a whole dir deleted / overwritten)
            # = changing the whole repo (previously dropped as an outside path)
            cfiles = [str(C.REPO_ROOT) if _above_repo(t) else t for t in gt if t != BW.UNKNOWN]
            cunknown = unknown or _unknown_in_repo(gt, gat, base)
            cnew = [str(C.REPO_ROOT) if _above_repo(t) else t for t in gnew]
        rc, msg = coord_gate(data, cfiles, unknown_in_repo=cunknown, new_trees=cnew, shell=True)
        if rc:
            return rc, msg + "\n(this shell command's write targets also go through the coordination gate)"
    extra = [BASH_UNKNOWN_REL] if unknown else []
    sure = [t for t in BW.write_targets(cmd, base, sure_only=True) if t != BW.UNKNOWN]
    rc, msg = pre_write(session, files, extra_rels=extra, claim=sure)
    if msg:
        msg += "\n(this shell command writes repo files, so it goes through the write gate too; read-only commands are unaffected)"
    return rc, msg


def pre_write(session: str, files: list[str], extra_rels: list[str] | None = None,
              claim: list[str] | None = None) -> tuple[int, str]:
    """claim: files recorded in the claims ledger once allowed (default = files; shell commands record only certain write targets)."""
    from . import features as F
    from . import rules as RL
    rels = [r for r in (_repo_rel(f) for f in files) if r] + list(extra_rels or [])
    if not rels:
        return 0, ""
    from . import machinegate as MG              # main worktree of a non-dev machine: write gate
    if MG.blocked(C.REPO_ROOT):
        return 2, MG.refusal_text(C.REPO_ROOT)
    try:
        missing = RL.unread(C.REPO_ROOT, session, rels)
    except (RL.RuleError, F.FeatureError) as e:
        if all(r.startswith((RL.RULES_DIR + "/", F.FEATURES_DIR + "/")) for r in rels):
            return 0, ""                  # fixing the rules / feature cards themselves: allow
        return 2, f"⛔ rules file or feature card is malformed, fix it first: {e}"
    if missing:
        return 2, gate_message(session, missing)
    _note_fresh_before_edit(session, rels)
    _claim(session, [r for r in (_repo_rel(f) for f in (files if claim is None else claim)) if r])
    return 0, ""


def findings_context(files: list[str]) -> str:
    """Before changing these files, look up the feature's past pitfalls via "file -> feature card". Injects only, never blocks; any exception -> "" (must not take the hook down)."""
    try:
        from . import findings as FD
        rels = [r for r in (_repo_rel(f) for f in files) if r]
        return FD.note_for(C.REPO_ROOT, rels) if rels else ""
    except (OSError, ValueError, KeyError, ImportError) as e:      # known errors reading the cache / looking up cards only allow
        _log_error(e)
        return ""


def _emit_findings(files: list[str]) -> None:
    note = findings_context(files)
    if note:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": note}},
                         ensure_ascii=False))


def _claim(session: str, rels: list[str]) -> None:
    """An allowed write = this session changed these paths (the commit-hygiene gate's ledger, claims.py). Ledger failures never block the write."""
    from . import claims as CL
    try:
        CL.claim(C.REPO_ROOT, session, rels)
    except OSError as e:
        _log_error(e)


QWEN_SHELL_TOOLS = ("run_shell_command", "Bash")


def qwen_pre(session: str, data: dict) -> int:
    """Qwen Code PreToolUse: the same write gate, dead-command gate, main-session coordination gate (aligned with Claude
    pre-write: no agent_type = main session, code dirs blocked, see docs/features/rules-gate.md) and domain coordination gate
    as Claude / Codex."""
    ti = data.get("tool_input") or {}
    if str(data.get("tool_name") or "") in QWEN_SHELL_TOOLS or ("command" in ti and "file_path" not in ti):
        cmd = _cmd_text(ti)
        why = bash_violation(cmd, data.get("cwd") or ti.get("directory"), data)
        if why:
            print(f"⛔ Gideon hook blocked: {why}. When a hook errors, fix the error itself.", file=sys.stderr)
            return 2
        rc, msg = bash_pre_write(session, cmd, data.get("cwd") or ti.get("directory"), data=data)
    else:
        target = str(ti.get("file_path") or ti.get("absolute_path") or "")
        if target:
            rc, msg = coord_gate(data, [target])
            if not rc:
                rc, msg = pre_write(session, [target])
        else:
            rc, msg = 0, ""
    if msg:
        print(msg, file=sys.stderr)
    return rc


def _note_fresh_before_edit(session: str, rels: list[str]) -> None:
    """A required doc about to be written (AGENTS.md / REVIEW_GUIDE.md / rules/) has a valid receipt now → note "read that version before writing", so post-edit
    can renew it (`_mark_edited_card`). Expired receipts aren't noted: this session never read the version another session changed; a small edit ⛔ earns a full receipt."""
    from . import rules as RL
    docs = [r for r in rels if r.endswith(".md") and (r in RL.ALWAYS_READ or r.startswith(RL.RULES_DIR + "/"))]
    if not docs:
        return
    rec = RL.Receipts(C.REPO_ROOT, session)
    for r in docs:
        if rec.has(r):
            rec.mark(RL.PRE_EDIT + r, rec.data[r])


def _mark_edited_card(session: str, path: str) -> None:
    """A required doc just written with a write tool (feature card, AGENTS.md / REVIEW_GUIDE.md, rules under rules/) = read: otherwise editing other files
    afterwards is blocked by the version you just wrote. Only post-edit of write tools counts;
    shell writes and gen rewrites don't (the session didn't write that content itself). AGENTS / rules also require having read the pre-write version (`_note_fresh_before_edit`)."""
    from . import features as F
    from . import rules as RL
    rel = _repo_rel(path)
    if not rel or not rel.endswith(".md"):
        return
    if rel.startswith(F.FEATURES_DIR + "/"):
        RL.Receipts(C.REPO_ROOT, session).mark(rel)
    elif rel in RL.ALWAYS_READ or rel.startswith(RL.RULES_DIR + "/"):
        rec = RL.Receipts(C.REPO_ROOT, session)
        pre = rec.data.get(RL.PRE_EDIT + rel)
        if pre and pre == rec.data.get(rel):   # renew only if what this session had read right before the write was that version (noted by pre_write)
            rec.mark(rel)


def _log_error(e: Exception) -> None:
    """Append to `.rules-gate/errors.log`: open via dir fd, never follow symlinks, never hang on a FIFO, only append to a regular file
    (opening by path with "a" after the log was swapped for a symlink / FIFO would write outside the repo or hang the hook)."""
    gfd = fd = -1
    try:
        gate = str(C.REPO_ROOT / _GATE_DIR)
        os.makedirs(gate, exist_ok=True)
        gfd = os.open(gate, _O_DIR)
        fd = os.open("errors.log", os.O_WRONLY | os.O_APPEND | os.O_CREAT | _O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0),
                     0o644, dir_fd=gfd)
        if stat.S_ISREG(os.fstat(fd).st_mode):
            os.write(fd, f"{type(e).__name__}: {e}\n".encode("utf-8", "replace"))
    except Exception:  # logging itself must never raise: main would catch it and fail open, swallowing pre-agent's block
        pass
    finally:
        for f in (fd, gfd):
            if f >= 0:
                os.close(f)


def main(event: str) -> int:
    """Hook entry: run `_main` and capture its output; when blocked (rc=2 / Stop decision=block) pass it through the gate
    deny ledger (denyledger.py) to append escalation text, then emit it unchanged. Every event and gate is recorded here."""
    import io
    from contextlib import redirect_stderr, redirect_stdout
    try:
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
        sys.stdin = io.StringIO(raw)                  # _main still reads stdin itself
    except (OSError, ValueError) as e:
        _log_error(e)
        raw = ""
    out, err = io.StringIO(), io.StringIO()
    rc = 0
    try:                                              # session heartbeat (mainsession): used by proxy commit to decide "owner session has ended"
        from . import mainsession as MS
        _raw_d = json.loads(raw) if raw.strip() else {}
        _hb_sid = str((_raw_d.get("session_id") or _raw_d.get("conversationId") or "") if isinstance(_raw_d, dict) else "")
        MS.heartbeat(C.REPO_ROOT, _hb_sid)
    except SyntaxError as e:
        _log_error(e)
        return recover(event, raw, e)
    except (OSError, ValueError, AttributeError) as e:
        _log_error(e)
    try:
        with redirect_stdout(out), redirect_stderr(err):
            rc = _main(event)
    except SyntaxError as e:
        _log_error(e)
        return recover(event, raw, e)
    except Exception as e:  # noqa: BLE001 — a crashing hook must not lock people out: allow + log
        _log_error(e)
        if event == "calib-gate":
            err.write(f"⛔ [calib-gate] exception ({type(e).__name__}: {e}); cannot tell whether the calibration summary was read, blocking\n")
            rc = 2
        else:
            rc = 0
    o, e_ = out.getvalue(), err.getvalue()
    try:
        o, e_ = _ledger(event, rc, raw, o, e_)
    except Exception as ex:  # noqa: BLE001 — a broken ledger never changes the verdict
        _log_error(ex)
    sys.stdout.write(o)
    sys.stderr.write(e_)
    return rc


def _ledger(event: str, rc: int, raw: str, out: str, err: str) -> tuple[str, str]:
    """Blocked -> record; once the threshold is reached append the escalation text to the block message (stderr, or the reason in Stop / agy JSON)."""
    from . import denyledger as DL
    json_block = None
    if event in ("stop", "agy-pre", "agy-stop") and out.strip():
        try:
            j = json.loads(out)
        except json.JSONDecodeError:
            j = {}
        if isinstance(j, dict) and j.get("decision") in ("block", "deny", "continue"):
            json_block = j
    if rc != 2 and json_block is None:
        return out, err
    try:
        data = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        data = {}
    data = data if isinstance(data, dict) else {}
    if event.startswith("agy-") and "conversationId" in data and "session_id" not in data:
        from . import agyhooks as AH
        data = AH.normalize(data)
    msg = str(json_block.get("reason") or "") if json_block is not None else err
    ti = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
    cmd = _cmd_text(ti) if ti.get("command") else ""     # same body as the checks use (script from bash -lc, argument boundaries kept)
    full = cmd                 # on_deny redacts before truncating (with "…": replay matches by prefix, ⛔ reporting allow)
    cwd = data.get("cwd") or ti.get("workdir") or ti.get("directory") or ""  # same precedence as each CLI's hook for the working dir
    extra = DL.on_deny(C.REPO_ROOT, str(data.get("session_id") or ""), event, msg, DL.target_of(data, _repo_rel),
                       full=full, cwd=str(cwd), cmd=None if event in ("stop", "agy-stop") else bool(cmd))
    if not extra:
        return out, err
    if json_block is not None:
        json_block["reason"] = msg + "\n" + extra
        return json.dumps(json_block, ensure_ascii=False) + "\n", err
    return out, err.rstrip("\n") + "\n" + extra + "\n"


def _bg_env() -> tuple[str, bool]:
    from . import bggate as BG
    return os.environ.get("CLAUDE_CODE_ENTRYPOINT", ""), BG.is_waived(os.environ.get(BG.WAIVER_ENV))


def bg_pre(data: dict) -> tuple[int, str, str]:
    """Background work gate PreToolUse: returns (rc, stderr message, stdout JSON). NOTE uses additionalContext so the agent sees it."""
    from . import bggate as BG
    ep, waived = _bg_env()
    d = BG.decide_pre(tool_name=data.get("tool_name"), tool_input=data.get("tool_input"), entrypoint=ep, waived=waived)
    if d.action == BG.DENY:
        return 2, d.message, ""
    if d.action == BG.NOTE:
        return 0, "", json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                                         "additionalContext": d.message}}, ensure_ascii=False)
    return 0, "", ""


def bg_stop(data: dict) -> tuple[str, str]:
    """Background work gate Stop: returns (stdout JSON, stderr message); block = {"decision":"block","reason":…} + exit 0."""
    from . import bggate as BG
    ep, waived = _bg_env()
    d = BG.decide_stop(entrypoint=ep, payload=data, waived=waived)
    if d.action == BG.DENY:
        return json.dumps({"decision": "block", "reason": d.message}, ensure_ascii=False), ""
    from . import egogate as EG                   # ego TaskSpace wrap-up gate: unfinished spaces claimed by this session are bounced back
    e = EG.decide_stop(data)
    if e.block:
        return json.dumps({"decision": "block", "reason": e.message}, ensure_ascii=False), ""
    return "", d.message


def _main(event: str) -> int:
    raw = sys.stdin.read() if not sys.stdin.isatty() else ""
    try:
        data = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        data = {}
    if event in ("agy-session-start", "agy-pre", "agy-post", "agy-stop"):
        from . import agyhooks as AH
        fn = {"agy-session-start": AH.handle_session_start, "agy-pre": AH.handle_pre,
              "agy-post": AH.handle_post, "agy-stop": AH.handle_stop}[event]
        print(json.dumps(fn(data), ensure_ascii=False))
        return 0
    if event == "calib-gate":
        from ..agents import poolpick as PP
        return PP.calib_gate_run(raw, err_stream=sys.stderr)    # raw was read at the top of the function; reading again gives "" = gate always allows
    if event in ("codex-post", "codex-stop"):          # Codex PostToolUse / Stop (codexgate.py)
        from . import codexgate as CG
        if event == "codex-post":
            return CG.post(data)
        out = CG.stop(data)
        if out:
            print(json.dumps(out, ensure_ascii=False))
        return 0
    # pre-agent records too: when the parent starts a subagent, re-record from the CLI-given agent_type, voiding any record the session tampered with.
    # On failure: other events log the error and still run the gates (an exception reaching main used to fail the whole hook open); pre-agent refuses to start the subagent
    if event in ("session-context", "pre-bash", "pre-write", "pre-agent"):
        try:
            note_session_role(data)
        except Exception as e:  # any exception counts as a failed re-record (unreadable expert registry too)
            if event == "pre-agent":                  # decide to block first, then log (a logging failure never changes the block)
                print(ROLE_REFRESH_WHY.format(err=type(e).__name__), file=sys.stderr)
                _log_error(e)
                return 2
            _log_error(e)
    if event == "session-context":
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart",
                                                 "additionalContext": session_context(_context_is_dev(data), who=_context_dev_expert(data) or DEV_AGENT)}}, ensure_ascii=False))
        return 0
    if event == "pre-bash":
        cmd = str(((data.get("tool_input") or {}).get("command")) or "")
        why = bash_violation(cmd, data.get("cwd"), data)
        if why:
            print(f"⛔ Gideon hook blocked: {why}. When a hook errors, fix the error itself; if it truly can't be fixed, stop and report to the owner.", file=sys.stderr)
            return 2
        rc, msg = bash_pre_write(str(data.get("session_id") or ""), cmd, data.get("cwd"), data=data)
        if msg:
            print(msg, file=sys.stderr)
        if rc == 0:
            _, _, out = bg_pre(data)              # background Bash: note only, never block
            if out:
                print(out)
        return rc
    if event == "pre-agent":
        rc, msg, out = bg_pre(data)
        if msg:
            print(msg, file=sys.stderr)
        if out:
            print(out)
        return rc
    if event == "stop":
        out, msg = bg_stop(data)
        if out:
            print(out)
        if msg:
            print(msg, file=sys.stderr)
        return 0
    session = str(data.get("session_id") or "")
    ti = data.get("tool_input") or {}
    if event == "pre-write":
        target = str(ti.get("file_path") or ti.get("notebook_path") or "")
        rc, msg = coord_gate(data, [target], edit=ti)
        if not rc:
            rc, msg = pre_write(session, [target])
        if msg:
            print(msg, file=sys.stderr)
        elif not rc:
            _emit_findings([target])
        return rc
    if event == "post-read":
        from . import rules as RL
        rel = _repo_rel(str(ti.get("file_path") or ti.get("absolute_path") or ""))   # Qwen read_file uses absolute_path
        # only a full read counts: from line 1, without limit (Claude Read's offset counts from 1, so offset=1 is a full read too;
        # Qwen read_file (absolute_path) offset counts from 0, 1 = first line skipped, ⛔ counts)
        starts = (None, 0, 1, "", "0", "1") if ti.get("file_path") else (None, 0, "", "0")
        if rel and ti.get("offset") in starts and not ti.get("limit"):
            RL.Receipts(C.REPO_ROOT, session).mark(rel)
        return 0
    if event == "codex-pre":
        from . import rules as RL
        text = _cmd_text(ti)
        cwd = data.get("cwd") or (ti.get("workdir") if isinstance(ti, dict) else None)
        base = Path(cwd) if cwd else C.REPO_ROOT
        tool = str(data.get("tool_name") or "")
        # relative paths in a patch resolve against the session's cwd (resolving against the repo root checked the wrong files)
        files = [f if Path(f).is_absolute() else str(base / f) for f in RL.patch_files(text)]
        if files:
            rc, msg = coord_gate(data, files)          # apply_patch aligned with Claude pre-write: coordination gate first
            if not rc:
                rc, msg = pre_write(session, files)
            if msg:
                print(msg, file=sys.stderr)
                return rc
        # apply_patch itself is only a patch; other tools (Bash) whose text contains a patch header still go through the shell gates
        # (hiding a patch header in a shell command used to skip the dead-command / shell write gates). Old codex without tool_name is judged by patch header as before
        if tool == "apply_patch" or (files and not tool):
            return 0
        why = bash_violation(text, cwd, data) if text else ""
        if why:
            print(f"⛔ Gideon hook blocked: {why}. When a hook errors, fix the error itself.", file=sys.stderr)
            return 2
        if text:
            rc, msg = bash_pre_write(session, text, cwd, data=data)
            if msg:
                print(msg, file=sys.stderr)
                return rc
        return 0
    if event == "qwen-pre":
        return qwen_pre(session, data)
    if event == "post-edit":
        path = str((data.get("tool_input") or {}).get("file_path") or "")
        _mark_edited_card(session, path)
        cfg = str(C.REPO_ROOT / "config")
        if path.startswith(cfg) and path.endswith(".toml"):
            try:
                changed = gen.generate()
            except C.ConfigError as e:
                print(f"config validation failed, generated files not updated:\n{e}", file=sys.stderr)
                return 2
            if changed:
                print("regenerated from config: " + ", ".join(str(p.relative_to(C.REPO_ROOT)) for p in changed),
                      file=sys.stderr)
        return 0
    print(f"unknown hook event {event}", file=sys.stderr)
    return 1
